# Data Discovery

How we figure out what HMIP actually serves, vs. what our catalogue *claims* it serves.

`catalogue.py` is a port of mountainMath/cmhc's `cmhc_tables.R`. That R package is still actively maintained (last commit 2026-03), but its vignettes only exercise a narrow slice of the catalogue — Bedroom Type, Dwelling Type — so stale filter sets and dead table_ids in less-used dimensions can sit there for years without anyone noticing. This file is the running log of those finds.

---

## How HMIP signals "no data"

HMIP returns `200 OK` with `"No data available"` in the body for both *no data exists* and *your request is malformed*. `is_empty_response()` catches both. When an entire dimension returns empty across every geography, suspect the request shape, not the data.

| Symptom | Likely cause |
|---|---|
| `200 OK` + `"No data available"` | Genuinely empty *or* over-constrained filters |
| `200 OK` + `"This data series is now archived"` | CMHC retired the series |
| `HTTP 500` for one (table, geo) only | HMIP backend bug for that combo |
| `HTTP 500` for every geo of a table | Dead table_id — add to `validity.BROKEN_TABLE_IDS` |

---

## Default stance: missing data is suspicious, not accepted

When a parquet, map, or chart comes back with conspicuously sparse data — half the rows missing, a whole region greyed out, a column that's null everywhere — **do not assume the data is genuinely unavailable.** That's the same assumption that hid the bedroom-filter bug for years upstream. The default behavior is to investigate; assumed-empty is a hypothesis that has to be defended.

Order of operations when something looks empty:

1. **Verify against the source.** Hit the HMIP web view, the StatsCan table page, or the originating CSV directly. If the source shows data and we don't have it, the gap is in our pipeline.
2. **Probe the request shape.** Run `scripts/probe_table.py <id> --geo <name>`. If the bare form returns data but the catalogue form doesn't, a stale filter is suppressing the result silently.
3. **Trace the parse.** Open the raw CSV in `data/raw/`. If the values are `**`, that's CMHC's confidentiality suppression — real absence. If the values are present in the CSV but missing from parquet, the bug is in `tidy()` or `build_parquet`.
4. **Check the join.** When integrating across data sources (e.g. CMHC parquet vs Ontario MMA bulletin vs StatCan boundaries), confirm the join key actually links them. Name-based joins are brittle; CSDUID is the source of truth.
5. **Check for sibling sources.** CMHC suppresses small CSDs but Ontario's MMA bulletin reconstructs them via census-division rollups. StatCan publishes some series CMHC doesn't, and vice versa. When one source is sparse, ask which other source covers the gap.

Only after all five does "the data genuinely doesn't exist" become a defensible conclusion. Log the investigation below regardless of outcome — even confirmed-absences are useful so the next person doesn't redo the same work.

---

## Probe protocol

Use `scripts/probe_table.py` when a whole dimension returns empty everywhere, a table_id 500s deterministically, or the CMHC web view shows data we can't fetch.

```bash
uv run python scripts/probe_table.py 2.2.33 --geo "Prince Edward Island"
uv run python scripts/probe_table.py 9.9.9  --geo Canada --raw    # no catalogue lookup
```

It tries the bare form, the catalogue's filters, and leave-one-out variants — then prints which filter (if any) is the culprit. When it fingers a stale filter: log it below, fix `catalogue.py`, re-pull with `--refresh-empty-days 0`.

---

## Discovery surfaces beyond ExportTable

HMIP exposes a table-picker we can scrape to find TableIds the R package never knew about:

```
GET .../TableMapChart/TableMatchingCriteria?GeographyType=Province&GeographyId=24
    &CategoryLevel1=Primary+Rental+Market&CategoryLevel2=Vacancy+Rate+(%25)
    &ColumnField=RENTQUARTILE&RowField=20
```

Returns HTML listing every TableId matching the (geo, category, column, row) tuple. Worth a sweep when we want net-new dimensions.

---

## Sibling sources worth knowing about

This is the **CMHC data portal**, not a general housing-data portal. Other sources don't belong in our parquet output. But they're invaluable for *validating* whether a gap in our data is real or an artifact of pipeline / collection bugs. The pattern: if CMHC shows nothing, check a sibling that uses CMHC as input — if they have a number, the gap is real but reconstructable; if they also have nothing, the data genuinely doesn't exist.

| Source | What it gives | Why useful for verification |
|---|---|---|
| Ontario Ministry of Municipal Affairs and Housing — *Affordable Residential Units Bulletin* ([data.ontario.ca](https://data.ontario.ca/dataset/affordable-residential-units-for-the-purposes-of-the-development-charges-act-1997-bulletin)) | Avg market rent + affordability thresholds per Ontario LT/ST municipality (~414 rows). One CSV per release; current 2025-08 onward. | Built on top of CMHC RMS but uses **Census Division and MMAH Region substitutions** to fill in CSDs CMHC suppresses for confidentiality. The `Threshold applied` column documents the substitution method (`Rent; Base` = CMHC direct, `Rent; CD` = census-division rollup, `Rent; Region` = regional fallback, `Income; Base` = income-based when no market data). Great for confirming whether a CMHC-suppressed CSD genuinely lacks data or just lacks a publishable sample. |

A copy of the bulletin lives under `data/raw/ontario_gov/affordable_units/` for reference. It is **not** wired into the portal, parquet output, or app — those remain CMHC-only.

---

## Discovery log

Append-only. Newest at top.

### 2026-09-02 — Province-level Historical Time Periods were never requested; the mart held no provincial history at all

**Context.** Coverage audit of `data/marts/cmhc_rental.duckdb`, prompted by the question "do we have all the RMS data?" The Ontario province row carried 92 observations on a single date (October 2025), against 1990–2025 for every CMA. That triggered the "missing data is suspicious" default.

**Finding 1 — HMIP serves province-level time series; we filtered them out.** `validity.is_valid_for_geo` admitted only `breakdown == "Centres"` at `TYPE_PROVINCE`, so all 19 Rms Historical Time Periods tables evaluated `False` for Ontario and were never fetched. Requesting them directly returns the full series:

```
2.2.1 @ Ontario  ->  "Historical Vacancy Rates by Bedroom Type / 1990 to 2025"  (2,406 bytes)
2.2.1 @ Canada   ->  same shape, national series
```

Sampled 18 Historical Time Periods tables across all six surveys at Ontario: **17 returned data**. The one failure (`Seniors 3.8.6`) 500s at every geography, so it is unrelated. The exclusion was not empirically grounded — it cost us the provincial *and* national history for every survey.

**Finding 2 — the same rule blocks Canada.** The `geo is CANADA` branch admits Provinces/Centres breakdowns or `geo_filter in CANADA_AGG_FILTERS`; the time-series tables carry `geo_filter='Default'`, so they are rejected there too. Not yet fixed — the mart is Ontario-scoped, so it changes nothing downstream until a national mart exists.

**Finding 3 — the April (spring) RMS is unreachable through the current catalogue.** `_expand_rms_timeseries` sets `season: ["October", "April"]`. HMIP honours only the **first** value: requesting `["October","April"]` returns the October series, `["April","October"]` returns April, `["April"]` returns 9 spring readings (2007–2015). Every Rms row in the archive is therefore October, and the spring survey is absent. Fix is a second catalogue entry per time-series table with `season=["April"]` plus a distinct storage key — not done here.

**Also confirmed genuine absences** (probed, not assumed):

| Apparent gap | Probe | Verdict |
|---|---|---|
| 793 Ontario CTs in the lookup missing from the mart | 12 sampled Toronto CTs, `2.2.1` | all "No data available" — real |
| 407 non-CMA-member Ontario CSDs never pulled | 14 sampled (Hanover, Goderich, Dryden, Fort Frances, …) | all empty — CMHC doesn't publish there |
| Windsor CMA series starts 2023, not 1990 | `2.2.1 @ Windsor` | HMIP itself returns only 2023–2025 — upstream, not a pull failure |
| Essa CA absent (43 Ontario CMAs/CAs in lookup, 42 in mart) | `2.2.1 @ Essa` | empty upstream |
| An unmapped Rms dimension might exist | swept `2.2.1`–`2.2.40` at Toronto | every uncatalogued id 500s; the 19-pair Rms surface is complete |

**Action taken.**
1. `validity.is_valid_for_geo` now admits `Historical Time Periods` at province level (`geo_filter == "Default"`). Guarded by three tests in `tests/test_validity.py`, including one asserting all 19 Rms series pass.
2. `scripts/backfill_province_timeseries.py` — fetches province-level Historical Time Periods tables, writes the raw CSVs into `data/raw/` under the normal layout, and merges the rows into an existing mart without a full re-pull. Metric ids, dimension labels and the materialized-table specs are imported from `build_dmt_rental` so the two cannot drift. Idempotent; `--dry-run` reports without writing.
3. Ran it for Ontario vacancy rates: **+884 rows**, 1990–2025, across all five vacancy dimensions (Bedroom Type, Year of Construction, Structure Size, Rent Ranges, Rent Quartiles 2012–2025). Verified byte-for-byte that no non-Ontario row changed.
4. `scripts/compact_mart.py` — `COPY FROM DATABASE` into a fresh file. DuckDB never returns freed pages to the OS, so the backfill's drop-and-recreate of the 25 metric tables grew the mart 40 MB → 63 MB for 884 added rows. Since the mart is a tracked binary, that bloat would be committed and pushed as a new blob each time. Compaction brought it to 38.8 MB — below the pre-backfill size, because it also reclaimed dead space left by earlier rebuilds.

**Interaction with the 2026-06-18 correctness pass.** The two landed independently and were reconciled on rebase. The backfill now imports `_apply_reliability_sentinel` and `_add_is_canonical` from `build_dmt_rental` alongside the metric map, so the rows it writes carry the `'n/a'` sentinel and participate in canonical selection. `is_canonical` cannot be set per-table on the way in — it is a property of all the rows for a geography — so the script recomputes it across `geo_id = 'ON'` after inserting. That is what resolves the duplicate the audit had flagged separately: October 2025 was published through both the snapshot path (`2.1.1.1`) and the new series path (`2.2.1`), and the series row now wins the tie-break, leaving 953 canonical rows of 976 at Ontario. All four mart invariants re-checked afterwards (canonical uniqueness, canonical existence per key, `reliability IS NULL ⇔ is_suppressed`, `_meta` agreement).

**Still open.** The other six Rms metrics at province level (`--series all` fetches them), Canada-level series, the April survey, and the Neighbourhood / Survey Zone rows that `build_dmt_rental._assign_geo_level` fetches and then discards for want of a matching `geo_level`.

### 2026-06-17 — 11 tables deterministically 500 at CT level (4 derived Rms series + all 7 Srms); handled with a run-time skip, not a catalogue/validity edit

**Context.** First real Ontario CT pull (Rms, post the 2026-06-16 leaf-redundancy guard → 19 tables/CT). Three runs in, the resume appeared to be "all 500s." Investigated rather than denylisting blind.

**Finding — it was never a block; specific tables are down at CT.** Single-shot probes (no concurrency, no retries) cleanly split the not-yet-pulled tables into 500 vs ok, while known-good tables (`2.2.1`, `2.2.6`) and a Toronto-CMA query returned data under identical conditions. So this is **table-specific, not throttling.** Eleven tables 500 for every CT:

| Survey | table_id | Series / Dimension |
|---|---|---|
| Rms | `2.2.4`  | Vacancy Rate / Rent Ranges |
| Rms | `2.2.33` | Vacancy Rate / Rent Quartiles |
| Rms | `2.2.12` | Average Rent Change / Bedroom Type |
| Rms | `2.2.31` | Summary Statistics |
| Srms | `4.2.1` `4.2.3` `4.2.4` `4.2.5` `4.4.2` `4.6.1` `4.6.2` | **all 7** — Condo vacancy/rent/universe, % condo rented, other secondary |

Two structural reads:
- **All of Srms 500s at CT.** Secondary/condo rental is a CMA-level survey (publishes for ~8 Ontario CMAs); it doesn't exist at tract granularity, so HMIP errors instead of returning empty. The remaining good Rms tables (Availability, Average/Median Rent, Rental Universe, core Vacancy) all return data — so CT coverage = **15 Rms tables, no Srms**, which is correct, not a gap.
- **The 4 Rms are "derived" series** (rent-*range*/quartile vacancy, rent *change*, summary stats) HMIP doesn't generate at CT.

**Why this hurt.** Errors are never cached (no CSV, no empty marker), so every resume re-fires them — and as the good tables complete, each restart concentrates ever more on the doomed ones, looking like "all 500s." With the broken tables sitting early in catalogue order, each costs a full CT sweep of failures before the run reaches real data behind it.

**Why a run-time skip, not a `BROKEN_TABLE_IDS` / validity edit.** (1) These tables work fine at CMA/province — a *global* denylist would suppress valid data. (2) They're **flaky, not provably dead**: `2.2.4` served 210 results in run 1 before going hard-500 in runs 2–3. Baking an "invalid at CT" claim into the data model would risk exactly the stale exclusion this file exists to fight ("missing data is suspicious"). So the fix is a `bulk_pull(exclude_tables=…)` param exposed as `pull_cts.py --exclude-tables` — a visible, recorded, this-run-only choice that leaves catalogue + validity untouched. Drop the flag and re-run to re-probe; errors don't cache, so it backfills automatically.

**Also done this session.** Retry backoff shortened (`MAX_RETRIES=2`, base 0.5s → worst-case 1.5s vs the old 7s) so a deterministically-failing table is cheap to skip past wherever it sits in the order — `src/cmhc/hmip.py`.

**Action taken.** `exclude_tables` added to `bulk.bulk_pull`; `--exclude-tables` on `pull_cts.py`. Recommended CT command:
```
uv run python scripts/pull_cts.py --surveys Rms --concurrency 3 \
  --exclude-tables 2.2.4,2.2.33,2.2.12,2.2.31,4.2.1,4.2.3,4.2.4,4.2.5,4.4.2,4.6.1,4.6.2
```

**To revisit.** Re-probe the 4 Rms IDs on a future pull (they may be intermittently up). If any Srms ever returns CT data, that contradicts the CMA-level-survey read and is worth a note. A `probe_table.py <id> --geo "CT …"` sweep is the check.

**Refs.** `src/cmhc/bulk.py`, `scripts/pull_cts.py`, `src/cmhc/hmip.py`. Related: 2026-06-16 leaf-redundancy guard (below); the per-(table, CMA) 500 pattern in PROGRESS.md issue 1b is the same family one level up.

---

### 2026-06-16 — At a CT (leaf geo), sub-CMA geographic breakdowns are pure redundancy, not data — CT Rms sweep cut 91→19 tables/CT

**Context.** Sizing the never-run Ontario CT pull (PROGRESS.md open item #10). The current validity filter calls **91 Rms tables valid per CT** → 216,762 requests over 2,382 CTs (~8.5 h at the safe concurrency). Initial hypothesis: the sub-CMA breakdowns (Survey Zones / Census Subdivision / Neighbourhoods / Census Tracts) would return empty at CT level — a CT has nothing below it to enumerate — and could be skipped as wasted requests. **Verified before optimizing; the hypothesis was wrong in a way that matters.**

**Finding — they don't return empty, they echo the CT's own row.** Probing one table per breakdown family at a data-bearing Toronto CT (`CT 5350004.00`):

1. The four sub-CMA breakdowns each return `200 OK` with a *single* data row (empty index cell — the "single-geo query at the geo itself" shape `tidy()` already preserves as `sub_geography=null`). Not the `"No data available"` sentinel. A naive "skip because empty" guard would have **written real data to empty markers** and lost it.
2. The four breakdowns are **byte-identical to each other** at the CT — querying a leaf with any sub-CMA *geographic* breakdown yields the same row. Confirmed on a non-suppressed CT: `,2.2,c ,1.4,d ,**,,**,,1.5,a ,` for all of `2.1.1.3/.4/.5/.6`.
3. That shared snapshot row **equals the latest period of the corresponding Historical Time Periods table**, value-for-value and reliability-for-reliability (`2.1.1.6` vs `2.2.1` @ 2025-10, byte-exact after `tidy`). All 19 snapshot `(series, dimension)` groups have such a time-series sibling (19/19).

So at a leaf geo the 72 snapshot tables collapse to 19 distinct snapshots, each a strict subset of a time-series table. The **19 Historical Time Periods tables are a complete superset** — keeping only them loses nothing.

**Action taken.** `is_valid_for_geo` now rejects `SUB_CMA_BREAKDOWNS` for `TYPE_CT` (CSD path unchanged — at a CSD those breakdowns enumerate real children, which is where the 2026-06-09 461k-row recovery came from). CT Rms sweep drops **91→19 tables/CT** (~217k→~45k requests, ~8.5 h→~1.7 h) with **zero data loss**. Two tests added (`test_ct_skips_sub_cma_geographic_breakdowns`, `test_ct_keeps_time_series_breakdown`).

**Scope / caveat.** Byte-verified for **Rms** (the planned `--surveys Rms,Srms` pull; Srms is already time-series-only). Census and Scss have the same structural shape (sub-CMA breakdowns + a Historical Time Periods sibling) and the guard trims them too, but they were **not** byte-verified — re-confirm with `probe_table.py` before a CT pull of those surveys. "Snapshot"-breakdown tables (Seniors) are *not* geographic and are deliberately kept.

**Refs.** `src/cmhc/validity.py` (CT guard), `tests/test_validity.py`. Reuses the existing `SUB_CMA_BREAKDOWNS` constant.

---

### 2026-06-13 — Static parser: "parses without error" silently over-counts; two correctness gates needed

**Context.** Building the static-table parsing layer (`cmhc.static.matrix` engine + `specs.py` registry, see PLAN.md). Most static files are the same wide matrix — geographies down the rows, periods or categories across the columns, with multi-sheet files carrying one extra dimension in the sheet name (census year, tenure). One configurable engine reads a typed `MatrixSpec` per table. The question was which of the downloaded files the flat engine actually parses *correctly*.

**Finding — error-free ≠ correct.** Auto-detecting a spec per file and checking only that it threw no exception claimed **35 of 52** household-characteristics files parsed. Inspection showed many were silently wrong, in two distinct ways, each needing its own gate:

1. **Melted text-dimension column → an all-null `category`.** Tables like `senior-led-households` have a leading `Age group` / `Category` text column on top of geography × year. The flat engine melts that column as if it were a value column; every cell is non-numeric, so it becomes a `category` that is **100% null**. *Gate: reject any output with an all-null category.*
2. **Dropped leading-dimension column → duplicate keys.** The income-**quintile** tables put a `Quintile` column between `Geography` and the year columns. `Quintile` isn't a period and isn't reliability, so the engine **drops** it — collapsing the 5 quintiles into duplicate rows with identical `(geography, period, category)` but different values. No error, plausible row counts, wrong data. The all-null gate misses it entirely. *Gate: reject any output with duplicate `(geography, period, category)` keys.*

With both gates, the real count is **17 clean** of 52: the rest are genuinely **multi-dimensional** (~20: a Tenure / Age group / Quintile / Visible-minority breakdown the flat engine can't represent — these await a multi-dimension engine mode) or **structural** (~15: no detectable header row, or one-sheet-per-province "by-geography" files).

**Secondary bug — the metric banner.** For single-metric tables the engine took `category` from the sheet's first cell. On the CMHC "Canadian Housing Observer" files that cell is a branding banner (`CANADIAN HOUSING OBSERVER`, or the French `L'OBSERVATEUR DU LOGEMENT AU CANADA`), not the metric. Fixed by sourcing the metric from the catalogue **page title** instead (reliable, scraped `<h1>`).

**Also seen.** One rental-market file (`rms-8-urban-vacancy-rate-by-rental-quintile-2019-10.xls`) is legacy **SpreadsheetML-2003 XML**, which calamine/`fastexcel` cannot open (`Invalid OLE signature`). Deferred; it overlaps HMIP Rms anyway.

**Action taken.** Engine + registry shipped; **18 tables spec'd** (mortgage delinquency + 17 household-characteristics), ~19k rows in `data/clean/static/`. `specs.py` documents that entries are admitted only after passing both correctness gates. housing-market-data (~38 files) excluded by design (HMIP/Scss overlap).

**Implications for future work.** The correctness gates are the admission test for every new static spec — re-run them when adding tables. The multi-dimension engine mode is the largest remaining static coverage lever (~20 household-characteristics tables, plus similar shapes in mortgage-and-debt). A flat-engine parse that "works" should never be trusted on a table with a leading non-geography text column.

**Refs.** `src/cmhc/static/matrix.py` (engine), `specs.py` (registry + gate note), `cmhc/wide.py` (shared melt primitive). Prior: 2026-06-11 (JS-injected downloads), 2026-06-13 render pass (below).

---

### 2026-06-13 — Full `--render` pass captured 66 JS-injected downloads; only 8 leaf pages still asset-less (all absorption tables)

**Finding.** Ran the queued full headless-render pass across the static-data-tables surface (`uv run --group scrape python scripts/build_static_catalogue.py --render`). It recovered the JS-injected downloads the 2026-06-11 entry predicted, taking the catalogue from 62 to **128 of 136** pages with a captured asset.

| | before | after |
|---|---|---|
| pages with assets | 62 | 128 |
| total assets | 62 | 128 |
| discovery `html` / `render` / none | 62 / 0 / 74 | 62 / 66 / 8 |

By section, the three highest-value domains are now fully captured: household-characteristics 52/52, mortgage-and-debt 18/18, rental-market 20/20. Only **housing-market-data** still has gaps (38/46).

**The 8 remaining asset-less pages** are all in housing-market-data and all describe **absorption / unabsorbed inventory**:

- `average-months-unabsorbed-life-inventory-{dwelling-type, intended-market}`
- `units-absorbed-{dwelling-type, intended-market}`
- `units-unabsorbed-{dwelling-type, intended-market}`
- `units-unabsorbed-for-more-than-one-month-{dwelling-type, intended-market}`

**Likely not a real loss.** This is absorption data, which the **Scss** survey already covers via HMIP (starts / completions / unabsorbed inventory — see PROGRESS.md). The 8 are the one static domain that *overlaps* HMIP rather than extending it, so a render miss here costs little. Two plausible causes for the empty result, not yet distinguished: (a) the page embeds an interactive widget with no downloadable xlsx, or (b) the asset loads through a DOM path the network-idle wait + DOM regex doesn't reach. Flagged for a manual DevTools look rather than chased — low priority given the HMIP overlap.

**Action taken.** `data/static_catalogue.json` rewritten with the full asset set + per-page `discovery` field. Run log: `data/logs/static_render_*.log`. The 2026-06-11 caveat ("treat a 0-asset entry as not-yet-discovered") now applies only to those 8 housing-market-data pages.

**Implications for future work.** The inventory step (PLAN.md static sequence #1) is done — the full set of files-to-parse is now visible. Next is fixing the shared long-format contract + standing up `src/cmhc/static/`, then the mortgage-delinquency parser as the first vertical slice. The 8 absorption pages should be diffed against existing Scss coverage before deciding whether they're worth a manual capture at all.

**Refs.** Scraper: `scripts/build_static_catalogue.py` (`--render`). Catalogue: `data/static_catalogue.json`. Prior entry: 2026-06-11.

---

### 2026-06-11 — Half the static-data-table downloads are JS-injected, invisible to the httpx scraper (mortgage delinquency among them)

**Finding.** Asked whether CMHC publishes **mortgage delinquency** data. It does — but not where the project was looking.

- **HMIP: no.** The HMIP catalogue (`catalogue.py`) covers Rms, Scss, Srms, Census, Seniors, Core Housing Need only. No mortgage / delinquency / arrears / credit series. Confirmed by grep; consistent with RESEARCH.md's note that the Mortgage-and-Debt domain is "Unique — not served by HMIP."
- **Static data tables: yes.** A dedicated leaf page, *"Mortgage Delinquency Rate: Canada, Provinces and CMAs"* (`mortgage-and-debt` section), already in `data/static_catalogue.json` — but with **zero captured asset URLs**.

The deeper finding is structural: `build_static_catalogue.py`'s discovery method (httpx GET the leaf page, regex the HTML for `assets.cmhc…/….xlsx`) only works for pages that embed the asset URL in **server-rendered** HTML. **74 of 136 leaf pages** carry no asset URL in the server HTML at all — the download link is injected into the DOM by **client-side JavaScript** (the delinquency page's only inline `$.ajax` calls go to account/folder/email endpoints; the table itself is an Equifax-sourced widget rendered after load). The httpx scraper is blind to all 74.

| Section | Leaf pages | 0-asset (JS-injected) |
|---|---|---|
| household-characteristics | 52 | 43 |
| mortgage-and-debt | 18 | 13 |
| housing-market-data | 46 | 9 |
| rental-market | 20 | 9 |
| **All** | **136** | **74** (3 are archived stubs) |

The 74 are concentrated in exactly the domains RESEARCH.md flagged as the *strongest reasons to pull this surface* — demographic/income/Indigenous cuts (household-characteristics) and credit/delinquency (mortgage-and-debt). This is the unique, non-HMIP data, not filler.

**Steps run.**
1. Grepped `catalogue.py` + `src/` for mortgage/delinquency/arrears/credit → nothing (not in HMIP).
2. Found the delinquency leaf in `static_catalogue.json` with 0 assets; counted 0-asset pages across all sections (74/136).
3. `curl` of the delinquency page → HTTP 200, correct `<title>`, but **no `.xlsx` anywhere in the HTML**; only loader GIFs + a GTM iframe; inline `$.ajax` targets are account/folder/email only.
4. Confirmed via human DevTools: a Download button is present on the *rendered* page, with a real `href` (Copy-link-address worked). The href lives in the post-JS DOM, not the server HTML.
5. Built and validated a headless-render fallback (see Action) — it recovered the exact asset URL.
6. Verified the file: `…/mortgage-delinquency-rate-ca-prov-cmas-2012-q3-2025-q4-en.xlsx` → HTTP 200, 41,129 bytes, `Last-Modified: Wed, 25 Mar 2026`. Coverage 2012-Q3 → 2025-Q4. (polars can't open it yet — no `fastexcel` in the env; parsing is a later concern.)

**The URL is not constructible.** The pasted link was
`…/mortgage-delinquency-rate-ca-prov-cmas-2012-q3-2025-q4-en.xlsx?rev=960e3a3e-…`.
The asset slug is **abbreviated** (`ca-prov-cmas`, not the page slug `canada-provinces-cmas`), carries an **embedded date range** that shifts each release, and a **`?rev=` Sitecore GUID** cache-buster. Four guessed URLs from the page-slug convention all 404'd — confirming RESEARCH.md's "cannot construct URLs deterministically; must scrape each leaf page." The render fallback stores the clean no-`?rev=` form, which resolves fine (200).

**Action taken.**
- Added a **headless-render fallback** to `scripts/build_static_catalogue.py` (opt-in `--render`): the httpx pass runs as before, then for every 0-asset page it loads the page in headless Chromium, waits for network-idle, and regexes the live DOM (+ iframes) for the asset URL. Each leaf now records a `discovery` field (`"html"` | `"render"` | `null`). Playwright lives in a separate **`scrape` dependency group** so the headless-browser dep never touches the HMIP scraper or the default install. The script is already independent of `src/cmhc/` (the HMIP library) — the JS-rendering concern stays fully out of the HMIP path.
- Validated on the delinquency page: render recovered the asset URL on the first try.
- **Not yet run at scale** — the full 74-page render pass is queued, not done (see PROGRESS.md "Next steps"). This entry records the mechanism and the confirmed single case.

**Implications for future work.**
- The static catalogue is **understated by up to ~71 tables** (74 minus the 3 archived stubs) until the render pass runs. Anyone reading `static_catalogue.json` today should treat a 0-asset entry as "not yet discovered," not "no file exists."
- This is the project's first genuine need for a headless browser — exactly the trigger PLAN.md's "On headless browsers" section reserved it for. It is scoped to this one scraper; HMIP remains a plain POST.
- Once assets are captured, the per-table xlsx parsers are the next lift (merged title cells, multi-row headers — RESEARCH.md estimates ~10–20 lines each). Mortgage delinquency is the natural first parser given it's confirmed and small.

**Refs.** Leaf page: `…/data-tables/mortgage-and-debt/mortgage-delinquency-rate-canada-provinces-cmas`. Asset: `…/mortgage-debt/mortgage-delinquency-rate-canada-provinces-cmas/mortgage-delinquency-rate-ca-prov-cmas-2012-q3-2025-q4-en.xlsx`. Scraper: `scripts/build_static_catalogue.py` (`_render_assets`, `--render`). Source attribution: Equifax (named on the CMHC page).

---

### 2026-06-10 — CMHC vs StatCan name format drift (slash vs hyphen) was silently dropping 5 Ontario CSDs from the mart

**Finding.** While auditing the first build of `data/marts/cmhc_rental.duckdb` (the Ontario rental data mart), 5 CMA-member Ontario CSDs known to publish rental data were absent from the mart's `geographies` table:

| CSD (StatCan form) | CSD (CMHC HMIP form, in our parquets) |
|---|---|
| `Guelph/Eramosa (TP)` | `Guelph-Eramosa (TP)` |
| `Greater Sudbury / Grand Sudbury (CV)` | `Greater Sudbury - Grand Sudbury (CV)` |
| `McNab/Braeside (TP)` | `McNab-Braeside (TP)` |
| `The Nation / La Nation (M)` | `The Nation - La Nation (M)` |
| `West Nipissing / Nipissing Ouest (M)` | `West Nipissing - Nipissing Ouest (M)` |

The mart's filter was constructing `"{CSDNAME} ({CSDTYPE})"` directly from `src/cmhc/data/csds_ontario_cma_members.csv` (StatCan-sourced) and matching against the parquet's `geography` column (HMIP-sourced). The slash-vs-hyphen drift dropped the 5 CSDs silently — they had real data in the parquets but never landed in the mart.

**Why.** StatCan's CSD reference data uses forward slashes for compound names (`Guelph/Eramosa`, `Greater Sudbury / Grand Sudbury`); CMHC's HMIP renders the same names with hyphens. Both forms refer to the same CSDUID. No documentation flags the transformation — you only discover it when joining the two name spaces.

**Steps run.**
1. Compared lookup labels (570) against parquet `geo_name` set (374 distinct values), found 26 lookup entries with no parquet match.
2. Applied `s.replace("/", "-")` to lookup labels — 5 matches recovered, 21 still missing.
3. Confirmed the 21 still-missing CSDs have zero parquet rows across all 128 Rms+Srms tables = genuine CMHC non-publication, not a name bug. Those are now `has_data = FALSE` placeholder rows in the mart.

**Action taken.**
- Added `cmhc.geographies.normalize_name(name)` (`src/cmhc/geographies.py`) as the canonical name-normalization helper. Any future script joining StatCan reference data against HMIP-sourced parquets should import this rather than inline a replace.
- Updated `scripts/build_dmt_rental.py` to normalize on both sides of the comparison and store geo_name in HMIP's hyphen form (the analyst-visible canonical).
- Rebuilt mart: 5 CSDs recovered, +13,033 observations, `n_csd_with_data` 142 → 147.
- Logged here.

**Implications for future work.**
- This is one instance of a general failure mode: any time we join CMHC parquets against StatCan reference data (or vice versa), name-format drift is a likely source of silent row loss. The safer join keys are canonical IDs (`CSDUID`, `CMA_UID`, `CT UID`) — text-name joins should always normalize.
- A proper geographic concordance catalogue sourced from StatCan's SGC/GAF and vintage-tagged is a longer-term need (PLAN.md defers; flagged in mart audit). For now: `normalize_name` covers the known cases; revisit if new drift patterns surface.

**Refs.** `cmhc.geographies.normalize_name`; mart build log; pre-fix mart `geographies` count 142 → post-fix 147; placeholder CSDs visible via `SELECT * FROM geographies WHERE NOT has_data`.

---

### 2026-06-09 — Srms publishes for 8 Ontario CMAs, not 4 — stale empty markers were hiding half

**Finding.** Prior pulls had Srms data for only 4 Ontario CMAs (Toronto, Ottawa, Windsor, St. Catharines – Niagara). Re-running `pull_cmas.py --province Ontario --surveys Srms --refresh-empty-days 0` recovered 4 additional publishing CMAs: **Barrie, Hamilton, Kitchener – Cambridge – Waterloo, London**. All 7 Srms tables now populate for 8 Ontario CMAs.

| Status | CMAs |
|---|---|
| Publishing (8) | Barrie, Hamilton, Kitchener – Cambridge – Waterloo, London, Ottawa, St. Catharines – Niagara, Toronto, Windsor |
| Empty (35) | The other 35 Ontario CMAs — confirmed `empty` across all 7 Srms tables |

**Why hidden.** Empty markers from a pre-fix pull were never expiring; default `pull_cmas.py` skips combos with existing markers. The 4 missing publishing CMAs (Barrie, Hamilton, KCW, London) all had stale markers from when CMHC had not yet published or when an earlier request shape returned empty.

**Steps run.**
1. `uv run python scripts/pull_cmas.py --province Ontario --surveys Srms` → 0 ok, 0 empty, **301 skipped** (all combos already had cached markers).
2. `uv run python scripts/pull_cmas.py --province Ontario --surveys Srms --refresh-empty-days 0` → 28 newly-`ok` (4 CMAs × 7 tables) + 28 skipped (the 4 already-`ok` CMAs × 7 tables) + 245 still-`empty` + 0 errors. Log: `data/logs/CMA_20260609T235800Z.jsonl`.
3. Rebuilt parquet. Srms rows: **1,716 → 3,432**.

**Implications.**
- The previous PROGRESS / DATA_DISCOVERY claim that "the 4 publishing CMAs are Toronto, Ottawa, Hamilton, Kitchener" was wrong — Hamilton and Kitchener do publish, but so do Barrie and London, and the prior pull happened to have Windsor + St. Catharines – Niagara instead. Real list is 8.
- **Other surveys with Ontario CMA scope (Census, Seniors, Core Housing Need) likely have the same problem.** Their coverage numbers in PROGRESS.md reflect the pre-fix empty markers; a `--refresh-empty-days 0` pass for those surveys at Ontario CMAs should be done before treating the row counts as final.
- If we ever add a per-(table, geo) validity filter to short-circuit Srms at the 35 non-publishing CMAs, the publishing-CMA list is now the 8 above.

**Action taken.** Parquet rebuilt; PROGRESS.md updated with new Srms row count + correct 8-CMA list; this entry logged. Not denylisting the 35 non-publishing CMAs yet — the validity filter optimization is tracked as PROGRESS.md issue #8.

**Refs.** Run log: `data/logs/CMA_20260609T235800Z.jsonl`. Catalogue rows: `src/cmhc/catalogue.py:191-197`.

---

### 2026-05-23 — Validity filter: skip CMA-scoped breakdowns for non-CMA CSDs

**Decision.** Tightened `is_valid_for_geo` to short-circuit non-CMA-member CSDs against Survey Zones / Neighbourhoods / Census Tracts breakdowns. Documented as a **removable optimization** in `validity.py`'s module docstring.

**Rationale.** Survey Zones, Neighbourhoods, and Census Tracts are statistical geographies defined inside CMAs — querying them at a CSD that doesn't belong to any CMA returns empty because the sub-units don't exist. The 881-sample evidence above shows 100% empty for these breakdowns on non-CMA CSDs (across 3 of ~17 RMS table_ids). Skipping them saves **21,571 requests off a full Ontario CSD sweep (52,234 → 30,663 jobs, –41%)**.

**Scope.** Currently Ontario only — the filter checks `geo.province_code == "35"` and consults `CSDS_ONTARIO_CMA` for membership. Other provinces fall through to the previous permissive behavior; the filter extends automatically once we add CSD-CMA-member lookups for them.

**What's preserved.** The filter still allows:
- `Census Subdivision` breakdown at non-CMA CSDs (returns the queried CSD itself; the single-empty-row case).
- `Historical Time Periods` at non-CMA CSDs (per-CSD time series; not yet sample-tested for emptiness, so we don't block it).

**How to undo.** Remove the `CMA_SCOPED_BREAKDOWNS` guard inside `is_valid_for_geo`'s CSD/CT branch. Reverts to the original permissive behavior. Useful if:
- CMHC starts publishing RMS at finer-than-CMA granularity for non-CMA areas.
- We want to re-run the 881-sample test to confirm continued emptiness.
- The CSD-CMA-member lookup goes stale (e.g., a 2026 census reshuffles CMAs and ours is from 2021).

Tests: `tests/test_validity.py`.

---

### 2026-05-23 — Non-CMA-member Ontario CSDs: 881-sample partial evidence of no RMS data

**Hypothesis under test.** Does CMHC's RMS publish rent / vacancy data for any of the ~406 Ontario CSDs that sit *outside* a Census Metropolitan Area? Our default pull (`pull_csds.py`) targets only the 168 CMA-member CSDs; this would matter for completeness if the non-CMA CSDs have publishable data we're missing.

**Test run.** `pull_csds.py --all --surveys Rms --concurrency 3`. Stopped after 881 requests because:
1. Cost projection was ~31 hours at observed throughput (~28 req/min, 7–10s per request) for the full 52,234-job scope.
2. The signal so far was unambiguous and continuing would just confirm a clear pattern.

**Results so far (881 requests over ~30 min, log file `data/logs/Ontario_CSD_(all)_20260524T024330Z.jsonl`):**
- **403 distinct Ontario CSDs sampled** (of 574 total) — a 70% sample of the universe, spanning all county clusters and CSD types (TP townships, IRI Indian reserves, MU municipalities, VL villages, T towns).
- **3 of ~17 RMS table_ids hit** so far (`2.1.1.3`, `2.1.1.4`, `2.1.1.5` — Vacancy Rate by Bedroom Type across Survey Zone / CSD / Neighbourhood breakdowns). The pull processes tables sequentially, so it hadn't reached the rent / availability / structure-size tables.
- **881 of 881 returned `empty`** (HMIP "No data available"). Zero `ok`, zero errors.

**What this is evidence for.** CMHC's RMS appears not to publish vacancy data at the CSD or Survey-Zone breakdown for non-CMA-member CSDs. The 100% empty rate across a diverse 70% sample is strong directional evidence.

**What this is NOT evidence for.** Several things could still be true:
- The remaining 14 RMS table_ids (Average Rent, Median Rent, Availability Rate, Structure Size, Year of Construction, Rent Ranges, etc.) might surface non-empty results for some non-CMA CSDs. We didn't test them.
- The remaining 171 unsampled CSDs (mostly later-alphabet names) might behave differently — unlikely given the spread of the 403 we did sample, but not proven.
- Non-RMS surveys at CSD scope (Census, Core Housing Need) were not in scope of this pull and could publish at non-CMA CSDs.

**Action.** Default of `pull_csds.py` stays at the 168-CMA-member subset (already the case — no change needed). The `--all` flag remains for anyone who wants to widen the sweep or test the remaining table_ids. **Not yet promoting this to a denylist rule** — the evidence is partial. If we ever revisit, the right finishing move is a smaller targeted run: all 17 RMS tables × ~30 sampled non-CMA CSDs to lock down the conclusion across the full RMS surface.

**Refs.** `data/logs/Ontario_CSD_(all)_20260524T024330Z.jsonl` (full 881-record log; queryable via DuckDB).

---

### 2026-05-23 — Census Division aggregates: MMAH has them, CMHC HMIP doesn't

**Finding.** Investigating whether we could build a CMHC-only Census Division (CD) map showed that **HMIP doesn't expose CD as a geography type at all.** CMHC's geo enum tops out at `Province → CMA → Survey Zone / CSD / Neighbourhood / CT`. No CD level. Survey Zones are CMHC's nearest-equivalent sub-CMA grouping but they don't align to StatCan census divisions.

The MMAH Affordable Residential Units Bulletin *does* publish CD-substituted values — and the substitution mechanic is documented in its data dictionary:

> Where data is unavailable, values are substituted based on the following:
> 1) price threshold for the upper-tier municipality or Census Division;
> 2) price threshold for the region.

Empirically verified by grouping LT/ST municipalities with `method = "Rent; CD"` in the Western MMAH region — they cluster perfectly by Census Division, every member of a CD sharing the same rent value:

| Census Division | 2BR rent | LT/ST municipalities |
|---|---|---|
| Wellington | $1,714 | Erin, Guelph-Eramosa, Mapleton, Minto, Puslinch |
| Bruce | $1,531 | Arran-Elderslie, Brockton, Northern Bruce Peninsula, South Bruce |
| Oxford | $1,477 | Blandford-Blenheim, East Zorra-Tavistock, Norwich, South-West Oxford, Zorra |
| Huron | $1,372 | Ashfield-Colborne-Wawanosh, Bluewater, Central Huron, Goderich, Howick, Huron East, Morris-Turnberry |
| Grey | $1,230 | Chatsworth, Georgian Bluffs, Grey Highlands, Hanover, Southgate, The Blue Mountains, West Grey |

**Where MMAH gets the CD value:** unclear and not documented in the bulletin or FAQ. The bulletin has zero UT (upper-tier) rows of its own — values only appear as substituted entries on LT/ST rows. Two plausible sources:
- A data-sharing arrangement giving MMAH access to CMHC RMS at the CD / upper-tier level (HMIP doesn't expose it publicly).
- MMAH computing CD rents themselves from underlying CSD data with suppression removed (they're a CMHC partner, may have un-suppressed access).

**Implication for this portal.** We can't replicate the CD rollup from CMHC public sources alone:
- Aggregating our public CSD parquet up to CDs would skip the ~44 suppressed CSDs and produce biased CD averages (a "Wellington County" computed only from Guelph would not reflect the rural townships at all).
- A CMHC-only CD map is therefore **not buildable accurately**. We deliberately skip it.

For map levels we *can* build accurately from CMHC alone:
- **CSD** (`2.1.11.4`) — sparse but honest. Suppression is CMHC's choice, not ours.
- **CMA** (`2.1.11.2` queried at the province level) — dense, full coverage at the CMA level.
- **Province** (`2.1.11.1`) — fully populated.
- **Survey Zone** (`2.1.11.3`) — sub-CMA, not investigated yet but available.

**Refs.** Data dictionary excerpt: `data/raw/ontario_gov/affordable_units/data_dictionary.csv` (rows describing TT&SUBST columns). Empirical analysis: see prior conversation; query is `bulletin.filter(method == "Rent; CD").group_by(rent).agg(municipalities)`.

---

### 2026-05-23 — CMHC suppresses small CSDs; MMAH bulletin confirms data exists

**Finding.** Many Ontario CSDs (e.g. Guelph/Eramosa, CSDUID 3523009) appeared as null in our rent parquet despite having raw CSVs on disk. Raw CSV shows CMHC returns `**` for every bedroom column — the confidentiality-suppression sentinel. 44 of 147 pulled CMA-member CSDs are fully suppressed across all bedrooms for the Total rent column.

Verified against the Ontario MMA Affordable Residential Units Bulletin (`data.ontario.ca`). It publishes per-municipality rents using CMHC RMS as its input — and where CMHC suppresses, MMAH substitutes the parent Census Division's rent (flagged `Rent; CD` in the bulletin's "Threshold applied" column). For Guelph/Eramosa the bulletin reports Studio $1,253 / 1BR $1,563 / 2BR $1,714 / 3BR+ $1,881 — all derived via Wellington CD rollup, none from the township's own sample.

**Why.** CMHC suppresses cells when survey sample size is too small to publish without identifying individual landlords. The data exists internally but isn't released at the CSD level for small townships. The MMAH bulletin's substitution methodology gives a *defensible estimate* for these CSDs but those are not CMHC's own measurements.

**Action.** None on the portal — we don't fold MMAH into our output because this is the CMHC portal. Logging the find so future investigations of "missing CSD rent" can confirm via MMAH before spending time hunting bugs.

**Refs.** Bulletin CSV: `data/raw/ontario_gov/affordable_units/bulletin_2025-08_onwards.csv`. Bulletin landing page: `https://data.ontario.ca/dataset/affordable-residential-units-for-the-purposes-of-the-development-charges-act-1997-bulletin`.

---

### 2026-05-23 — `tidy()` was dropping snapshot period + single-geo rows

**Finding.** Every snapshot-shape parquet row had `period = null` — a 2024 pull and a 2025 pull were indistinguishable. The period was always in the raw CSV (subtitle line like `October 2025 Row / Apartment Bedroom Type - Total`) but `tidy()` ignored anything above the comma-prefixed header. Deeper audit also found **22 logical Rms tables with 0 parquet rows despite 140–147 raw CSVs each**: when a sub-CMA breakdown is queried at the geo itself, HMIP returns a single row with an empty first cell, and our summary-row filter (`is_not_null() & != ""`) was wiping it. ~3,000 CSV files of sub-CMA pulls were silently disappearing.

**Why.** Two assumptions:
1. Period only lives in the data column. False — snapshot tables put it in the subtitle.
2. An empty first cell is always a summary row. False — when it's the only row, it represents the queried geo.

**Action.** `_slice_data_block` now returns `(body, lines, header_idx)`. New `_extract_subtitle_period` parses the subtitle (whole line, then 3/2/1-token prefixes). Summary-row filter only fires when other non-empty rows exist. Two regression tests added. Wiped `data/clean/` + rebuilt: **132 tables / 672,622 rows** (was 641,968), all snapshots now carrying a real `period`. Note: per-row period variance is real — HMIP returns each geo's most recent snapshot, and sparser geos sit on older data (e.g. `2.1.11.4` carries both 2012-10-01 and 2025-10-01).

**Pending.** CSD/CT pulls done before the bedroom-filter fix still have stale empty markers — re-run with `--refresh-empty-days 0 --surveys Rms`. Spot-check Scss/Srms/Seniors/Census parquets for the same `period = null` symptom.

**Refs.** `data/raw/Rms/2.1.4.1/Canada.csv` line 2 (subtitle); `tests/test_tidy.py::test_subtitle_period_attached_for_geo_breakdown`, `::test_single_geo_row_preserved`.

---

### 2026-05-23 — `bedroom_count_type_desc_en` filter was suppressing 9 RMS dimensions

**Finding.** Rent-ranges / rent-quartiles tables returned empty everywhere despite the CMHC web view showing PEI data from 2012–2025. Dropping `bedroom_count_type_desc_en` from AppliedFilters fixed it. Broadened the probe to every catalogue row that carried that filter (`extra="bedroom"` in `_RMS_SERIES`): **every one was being silently suppressed**.

| Series | Dimension | table_ids |
|---|---|---|
| Vacancy Rate | Year of Construction | 2.1.2.* / 2.2.2 |
| Vacancy Rate | Rent Ranges | 2.1.4.* / 2.2.4 |
| Vacancy Rate | Rent Quartiles | 2.1.33.* / 2.2.33 |
| Availability Rate | Year of Construction | 2.1.7.* / 2.2.7 |
| Availability Rate | Structure Size | 2.1.8.* / 2.2.8 |
| Average Rent | Year of Construction | 2.1.13.* / 2.2.13 |
| Median Rent | Year of Construction | 2.1.22.* / 2.2.22 |
| Rental Universe | Year of Construction | 2.1.27.* / 2.2.27 |
| Summary Statistics | (none) | 2.1.31 / 2.2.31 |

**Why.** These dimensions don't have bedroom as a sub-axis — the breakdown already partitions the rental stock. A bedroom filter on top narrows the cross-product to zero rows; HMIP returns `"No data available"`, indistinguishable from a real empty. The R package assigns `cmhc_bedroom_types` to every RMS Vacancy Rate row regardless of dimension — a bug we faithfully ported. No mountainMath/cmhc vignette exercises these dimensions, so it has sat there unnoticed upstream too. Worth filing an issue with mountainMath/cmhc when convenient.

**Action.** Dropped `bedroom_count_type_desc_en` from every RMS catalogue row. Re-pulled Canada + provinces with `--refresh-empty-days 0`: **96 previously-empty combos now return real data**, 23 legitimately empty, 0 errors. +14 logical tables / +16,306 rows from this fix alone.

**Pending.** Re-run CMA / CSD / CT pulls with the same flags for finer-geo gains. Probe other dimensions' filter sets — bedroom won't be the last stale R entry.

**Refs.** HMIP web view: `https://www03.cmhc-schl.gc.ca/hmip-pimh/en/TableMapChart/Table?TableId=2.2.33&GeographyId=11&GeographyTypeId=2`. R source: `https://raw.githubusercontent.com/mountainMath/cmhc/master/R/cmhc_tables.R`. Probe: `scripts/probe_table.py 2.2.33 --geo "Prince Edward Island"`.

---

### 2026-10-02 — Scss mart build: Canada's "All centres" total is quarterly and labels its total "Total" not "All"

**Finding.** Building the new Starts/Completions data mart (`build_dmt_scss.py`), the Canada-level rows for Starts/Completions (`5.7.2` / `5.11.2`, the "All centres" population-threshold bucket) came back with two surprises: the series is **quarterly** (`1990/Q1`, …) while every other geography/series in Scss is monthly, and the Dwelling Type total category is literally `'Total'`, not `'All'` like every other table in the survey.

**Why.** `5.7.2`/`5.11.2` are an older HMIP table family ("Historical ... by Dwelling Type (All Areas)") distinct from the `1.x` monthly Historical Time Periods family everything else in this mart comes from. They happen to be the only way to get a true Canada-wide national total (the `1.x` family's Canada-level entries are all population-threshold cuts — `10k`/`50k`/`Metro` — with no `Default`/`All` variant, per `validity.is_valid_for_geo`'s Canada branch). CMHC/the R package never reconciled the two families' category vocabulary.

**Action.** `build_dmt_scss.py` excludes the `10k`/`50k`/`Metro` Canada table_ids entirely (mixing them into the same canonical cell as the true total would silently corrupt it, not deduplicate it — they're a different cut, not a duplicate path) and normalizes `'Total'` → `'All'` for Dwelling Type specifically (`_normalize_canada_total_category`). Documented prominently in `docs/DATAMART_SCSS.md` "Known limits" since a naive analyst query summing Canada's quarterly rows against CMA/province monthly rows by `period` would silently misalign.

**Pending.** None — this is a stable upstream shape, not a bug to re-check. Worth keeping in mind if a future mart ever needs a Canada-level Under Construction figure: no `All` variant exists for it at all (only the three population-threshold cuts), so it simply isn't representable as a single national total from HMIP.

**Refs.** `data/raw/Scss/5.7.2/Canada.csv`, `data/raw/Scss/5.11.2/Canada.csv`.

**Update (same day).** Canada was dropped from the mart altogether — see the sawtooth entry below. The `'Total'`→`'All'` normalization and the bucket exclusion went with it; `build_dmt_scss._is_mart_table` now admits only `Default` time-series tables.

---

### 2026-10-02 — One malformed Ontario CSD lookup row 500s on every Scss table

**Finding.** The full Ontario CMA-member CSD Scss pull logged 60 deterministic HTTP 500s, all against a geography whose logged name was literally `" ()"` — an empty `CSDNAME` with an empty `CSDTYPE`, formatted by the usual `f"{CSDNAME} ({CSDTYPE})"` template. Every one of the ~60 valid Scss tables 500s for this one malformed entry; no other CSD is affected.

**Why.** `csds_ontario_cma_members.csv` (sourced from mountainMath/cmhc's `.rda` lookup) has at least one row with blank name/type fields. `geographies._load_csd_csv` builds a `Geography` for every row unconditionally, so `pull_csds.py` dutifully tries to query HMIP for it — and HMIP 500s rather than returning "No data available" for a garbled `GeographyId`. `build_dmt_rental.py` and `build_dmt_scss.py` both already defensively skip `CSDNAME is None`-style rows when building their *geography dimension* lookups (so this never surfaces in either mart), but that guard doesn't stop the *pull* from wasting ~60 requests (and 3 retries each) attempting it.

**Action.** None needed for mart correctness — the row is invisible to both marts by construction. Logged here so the 60 errors in a future pull's summary don't look like a new regression.

**Pending.** Could add a defensive filter in `geographies._load_csd_csv` (skip rows with blank `CSDNAME`/`CSDTYPE` at load time, same guard the two mart builders already apply) to stop wasting requests on it during future pulls. Low priority — 60 wasted requests out of ~10,080 is noise.

**Refs.** `data/logs/Ontario_CSD_(CMA-member)_20261003T000558Z.jsonl`, `data/logs/Ontario_CSD_(CMA-member)_20261003T004112Z.jsonl` (search `"outcome":"error"`). `src/cmhc/data/csds_ontario_cma_members.csv`.

---

### 2026-10-02 — Canada's "All Areas" Starts/Completions total has a large Q1/Q3-vs-Q2/Q4 sawtooth

**Finding.** After the full Scss mart build, Canada's quarterly Starts total (`5.7.2`) showed an implausible-looking pattern: 2026 Q1 51,211 units, Q2 11,108; 2025 Q1 47,309, Q2 13,705, Q3 70,446, Q4 10,494 — a consistent ~4-5x swing between odd and even quarters, every year back through the series. First reaction was "parsing bug." It isn't: `data/raw/Scss/5.7.2/Canada.csv` has these exact numbers verbatim, and the Apartment column alone shows the same pattern almost identically repeating (~37k in Q1/Q3, ~9k in Q2/Q4) for several consecutive years, which is a stronger tell than the total line alone.

**Why (unconfirmed).** Nothing in our pipeline transforms this value — it's a straight read of one CSV cell. The repeating, almost-identical magnitude of the swing year over year doesn't look like real construction seasonality (nobody builds 5x as many apartments in Q1 as Q2, every single year, to three-significant-figure consistency). The working hypothesis is a CMHC survey-methodology artifact — e.g. smaller/rural centres outside the monthly urban Starts survey get folded into this "All Areas" aggregate on a semi-annual or other non-monthly cadence, landing in specific quarters — but this is a guess, not verified against CMHC's methodology documentation or official release commentary.

**Action.** Did not alter the data (it's a faithful copy of CMHC's own published figure). Flagged prominently in `docs/DATAMART_SCSS.md` "Known limits" with an explicit warning not to use it for a headline "Canada starts this quarter" claim without checking CMHC's official release first.

**Pending.** Confirm against CMHC's published quarterly commentary or the mountainMath/cmhc package's own usage notes (if any) next time this series actually matters for an analysis. Worth checking whether the `10k`/`50k`/`Metro` Canada buckets (excluded from the mart, see the entry above) show the same sawtooth — if they don't, that would support the "rural/small-centre survey cadence" hypothesis; if they do too, the cause is elsewhere.

**Refs.** `data/raw/Scss/5.7.2/Canada.csv`, `data/raw/Scss/5.11.2/Canada.csv`.

**Update (same day, after the filter fix).** With Ontario correctly re-pulled, the Canada "All Areas" series doesn't reconcile: Ontario's own monthly starts sum to 44–62% of Canada's annual total (2019: 67,870 of 121,433; 2025: 62,561 of 141,954), where roughly a third would be expected. `5.7.2` ignores filters, so this isn't the filter bug. Canada dropped from `cmhc_scss.duckdb` rather than ship a national figure we can't reconcile. Cause still open.

---

### 2026-10-02 — SCSS filters: HMIP honours only the first value of a repeated filter key

**Finding.** An external review of the first `cmhc_scss.duckdb` build compared CMA totals against StatCan's copy of the same CMHC data (table 34-10-0154) and found Dwelling Type tables carrying ~1% of real apartment starts and ~55% of total starts, and Intended Market tables whose "All" equalled the Dwelling Type "Single" figure in 61,179 of 65,552 cells. Verified live against HMIP for Ottawa CMA, Aug 2026 starts (`1.2.1`):

| Filters sent | Apartment | All |
|---|---|---|
| catalogue (`dimension-18` = all 5 markets, `dimension-1` = all 5 types) | 0 | 366 |
| `dimension-18` full list only | 0 | 366 |
| `dimension-1` full list only | 841 | 1,235 |
| none | 841 | 1,235 |
| `dimension-18` = `["All"]` | 841 | 1,235 |

Mirror case on `1.16.1` (Intended Market): catalogue filters give Rental 0 / All 183 (= the Single figure); `dimension-1` = `["All"]` gives Rental 565 / All 1,235. Confirmed across every SCSS series at province, CMA and CSD level (e.g. Toronto under construction `1.9.3`: 4,151 → 91,584; Ontario completions `1.2.2`: 1,520 → 5,901). The Canada "All Areas" tables (`5.7.2`, `5.11.2`) return identical output with or without filters — unaffected.

**Why.** `SCSS_FILTERS` applied both `dimension-1` (Dwelling Type) and `dimension-18` (Intended Market) to every SCSS table, each with its full category list. `hmip._build_form` posts a list as repeated `AppliedFilters[i].Value` keys, and HMIP binds only the first one — so `dimension-18` became `Homeowner` and `dimension-1` became `Single`. Filtering a table's *own* breakout dimension is a no-op, which is why each table family was broken by the other dimension's filter only. HMIP returns 200 with plausible numbers either way, so nothing failed. Same mechanism as the RMS `season` filter (PROGRESS.md open item #13), which only ever returns October. Ported from mountainMath/cmhc, so the upstream R package likely has the same bug.

**Action.** Replaced `SCSS_FILTERS` with `SCSS_FILTERS_BY_DIMENSION`: each table pins the dimension it does *not* break out to exactly `["All"]` and leaves its own dimension unfiltered. Gotcha documented at the serialization site (`hmip._build_form`). Regression test `test_catalogue.py::test_scss_pins_the_other_dimension_to_all`. Added a build-time invariant to `build_dmt_scss.py` — the Dwelling Type "All" and Intended Market "All" totals must match for every (metric, geo, period) that has both, or the build fails. That check needs no external data and would have caught this before the mart shipped.

**Also found while verifying.** `1.2.6` (Share Absorbed at Completion) was 100% null — not suppression: HMIP publishes `93.2 %` and `tidy._parse_number` rejected the `%` suffix. Fixed; `test_tidy.py::test_parse_number_strips_trailing_percent`. That table alone was 327,760 of the mart's 720,544 "suppressed" rows; most of the rest were Homeowner-only cells genuinely empty for apartments (Toronto Length of Construction: 402 nulls before the fix, 4 after).

**Result.** Re-pulled Canada, Ontario and the 43 Ontario CMAs with the fixed filters: 516/516 CMA requests ok, 0 errors. That includes the 8 CMAs that used to 500 on 12 Scss tables (PROGRESS.md issue 1b) — those errors were most likely a side effect of the same bug. Rebuilt mart passes the new dimension-total check everywhere; Ottawa Aug 2026 starts 1,235 (was 366); Ontario apartment starts 2022 / 2024 are 50,803 / 45,936 vs StatCan's 51,055 / 46,096 — those are StatCan 34-10-0135 all-areas totals, not 34-10-0154 as first written (34-10-0154, centres 10,000+, gives 48,837 / 44,267; correction and figures from a second external review). Mart-wide suppression fell from 18% to 11% (14% once CSDs were added), all of it in the two per-unit metrics.

**Pending.** Ontario CSDs re-pulled later the same day (the 12 time-series tables only; 2,004 ok, 12 errors all on the blank-name lookup row) and added to the mart. Other provinces partially re-pulled. Not yet done: a month-by-month comparison against StatCan 34-10-0154 (the reviewer reports single-detached starts already match exactly in 5,028 of 5,904 CMA-months). Worth filing upstream with mountainMath/cmhc.

**Refs.** `scripts/probe_table.py 1.2.1 --geo Ottawa` reports "catalogue filters work as-is" for this exact bug — it only classifies ok / empty / HTTP error, so a filter that narrows without emptying passes. (The response size does shift when `dimension-18` is toggled: 12,913 bytes without it, 12,169 with.) Compare parsed values across variants, not outcomes. StatCan table 34-10-0154.

---

### 2026-10-02 — SCSS listing tables measure a different universe; province ≠ sum of CMAs

**Finding.** Two things surfaced rebuilding the Scss mart after the filter fix.

1. *The Centres listing is not a duplicate of the province series.* `1.1.1.3` (Starts, Centres breakdown) queried at Ontario returns a single row: "Starts by Dwelling Type (in Census Metropolitan Areas, Census Agglomerations, and other selected municipalities with at least 10,000 people)" — Aug 2026 total **3,882**. Ontario's own time series `1.2.1` gives **3,562** for the same month. Same category names (except `Total` vs `All`), different universe. The mart's `is_canonical` dedup had treated them as duplicate paths of one cell — 16 of 21 such "duplicates" carried different values — and the stray `Total` row survived as canonical. By contrast, listing tables queried at Canada (`1.1.1.2`, `1.4.1.2`, Provinces breakdown) did match Ontario's series exactly.
2. *The province series isn't the sum of its CMAs month by month.* Aug 2026 matches exactly (3,562 = sum of the 43 CMAs), which first suggested "province = CMAs + CAs". It doesn't hold generally: 2,066 of 2,200 (count-metric, month) pairs differ. Annually the CMAs sum to 88–98% of Ontario (1990: 88%, 2025: 98%); single months differ in both directions (Jan 2026 starts: CMAs 5,676 vs Ontario 4,267; Mar 2026: 3,494 vs 5,042; Feb, May, Jul, Aug 2026 match exactly). The pattern looks quarterly.

**Why.** (1) HMIP's listing breakdowns aren't just re-cuts of the per-geo time series — the Centres listing at a province aggregates a broader set of municipalities than the province's own series. (2) Unknown. Plausibly smaller centres are surveyed on a quarterly cycle and land in the province series and the CMA series in different months; that would also fit Canada's Q1/Q3 sawtooth. Not confirmed.

**Action.** `build_dmt_scss._is_mart_table` now admits only each geography's own `Historical Time Periods` tables (`geo_filter = Default`) — 12 table_ids. Listing tables add only the latest month for geos the mart already queries directly, so nothing is lost. Every cell now has one source; `is_canonical` is TRUE throughout. (2) is documented in `docs/DATAMART_SCSS.md` "Column conventions" with the advice to compare levels on annual totals.

**Related, at CSD level.** Summing a CMA's CSDs reproduces the CMA exactly in 98% of 2020s months but only 64% of 1990s months, always summing *low* where it differs (full series: Midland 61%, Hawkesbury 71%, Hamilton 82%). The CSD list is 2021-census vintage, which fits 1998–2003 amalgamations and CMA boundary growth; Hawkesbury also extends into Quebec. Unlike (2), this has a plausible mechanism and a clear time trend.

**Pending.** Root cause of (2). The rental mart's `is_canonical` makes the same "listing = duplicate" assumption for Rms — worth checking whether its non-canonical rows carry the same values as their canonical twins, the way this check did for Scss.

**Update (same day).** (2) is mostly explained — see the next entry: 20 CMAs publish quarterly and the province books them in quarter-end months. The annual range is 87–98% (1993 low), not 88–98% as first written.

**Refs.** `data/raw/Scss/1.1.1.3/Ontario.csv` (subtitle states the ≥10,000 universe). Mismatch query: join `scss_observations` non-canonical rows to their canonical twin on (metric_id, geo_id, period, dimension, category) and compare `value`.

---

### 2026-10-02 — SCSS: quarterly areas, a 2023–24 completions gap, and build provenance

**Finding.** A second external review of the rebuilt mart flagged nine points; seven checked out against the data, two were scoping notes (their own build now runs the CMA-by-CMA StatCan 34-10-0154 comparison; the guide's relative links broke outside this repo).

1. *Quarterly areas.* 20 of the 43 CMAs and 46 CSDs publish quarterly, not monthly — rows only in Jan/Apr/Jul/Oct (`tidy._parse_period` dates `2026/Q1` as 2026-01-01). This explains most of the province-vs-CMA gap logged above: in 2026 the province equals the sum of the 23 monthly CMAs exactly except in quarter-end months, where it books the quarterly areas. Jan 2026 CMA excess (5,676 − 4,267) = the quarterly areas' Q1 total, 1,409. Before 2020 the monthly CMAs never match exactly; that part is unexplained.
2. *2023–24 completions gap.* Completions are 0 for all of 2023 and 2024 in 20 CMAs (17 quarterly + Kawartha Lakes, North Bay, Sarnia) and 55 CSDs, all with completions before and after; Owen Sound, Stratford, Tillsonburg have the same hole in a different shape. It carries into Absorbed Units (~0), Length of Construction and Share Absorbed (all `**`), and Under Construction, which inflates because nothing is drawn off the stock (Collingwood + Timmins + Sarnia + North Bay + Kawartha Lakes: 13,700 → 21,558 → 31,470 for 2022–24, back to 23,109 in 2025). Starts and the province series are unaffected. Not real zeros — a collection gap.
3. *Absorption scope.* HMIP's table titles say "Absorbed Homeowner and Condominium Units" and "Inventory of Completed and Unabsorbed Homeowner and Condominium Units" — sold units only, no rental; Absorbed Units' Intended Market has Homeowner / Condo / All only. The `Unknown` intended market appears only for Starts and Under Construction.
4. *Provenance.* `_meta.portal_commit` was `git rev-parse HEAD`: the first (bad) Scss mart reads `81d62f1` though it was committed in `967b029`, and the rebuilt one read `967b029` though built from uncommitted code.
5. *Attribution.* The Ontario apartment-starts check compared against StatCan 34-10-0135 (all areas), not 34-10-0154 (centres 10,000+).

**Why.** (1) CMHC surveys smaller CAs quarterly. (2) Unknown — the timing and the set of places (CAs and their municipalities) suggest CMHC stopped or deferred completion follow-ups in smaller centres for two years. (4) `rev-parse HEAD` can't see a dirty working tree.

**Action.** Docs only for (1)–(3) and (5): `DATAMART_SCSS.md` and `SCSS_GUIDE.md` now describe quarterly areas, the gap (with an exclusion query), absorption scope, and the corrected StatCan table; the guide uses plain repo paths so it reads correctly when shipped beside the `.duckdb`. The gap cells are left in the data, not nulled. (4): both mart builders now record `git describe --always --dirty`; commit code before rebuilding a mart so `_meta` names the exact code.

**Pending.** Cause of the 2023–24 gap. Whether to null or flag those cells decided 2026-10-04 (next entry). Still open: whether to re-date quarterly rows (project-wide convention is start-of-period).

**Refs.** `SELECT geo_name FROM starts_by_dwelling_type GROUP BY 1 HAVING count(DISTINCT extract(month FROM period)) < 12`; gap query in `data/marts/SCSS_GUIDE.md`.

---

### 2026-10-04 — SCSS 2023–24 reporting gap: nulled algorithmically, Under Construction left alone

**Decision.** For the 2023–24 Completions/Absorbed Units reporting gap (previous entry), null
the affected cells (`value`/`reliability` → NULL, `is_suppressed` → TRUE) rather than leave
them as 0 with only documentation pointing at them. Leave Under Construction's resulting
inflation alone — it's a real number CMHC published, not itself a withheld or malformed cell.

**Why.** A 0 that's really "nothing recorded" behaves identically to a 0 that's really "zero
units" for any query that doesn't know to check the docs first — `SUM(n_completions)` silently
undercounts either way. That's the same failure mode as the original filter bug: a wrong number
that looks plausible. Marking it `is_suppressed` (the mart's existing withheld-cell signal)
protects a query that doesn't read the docs, the way the filter bug's victim couldn't have. Under
Construction is different in kind: CMHC did publish that number, inflated or not, and nulling it
would substitute our judgment for their publication rather than flag a gap in it.

**Design: detect the gap algorithmically, not as a hardcoded year list.** The risk of hardcoding
`[2023, 2024]` is a false negative later (CMHC does this again in some other year, mart doesn't
catch it) and a false positive now (a lone small township's genuine zero year, if it happened to
land in 2023 for an unrelated reason, would get nulled by a blunter per-geo rule with no
cross-sectional check). Implemented as two stages in `build_dmt_scss.py`:

1. **`_find_reporting_gaps`** counts, per year, how many geographies drop from a nonzero annual
   total to zero (`dropouts(Y)`). Across 1990–2026 the median is ~2/year for both metrics, worst
   non-gap year 6 (Completions) / 4 (Absorbed Units). 2023 hits 75 (Completions) / 16 (Absorbed
   Units); 2024 hits 14 / 12. A year is a *candidate* gap year at `dropouts(Y) >= 10` —
   comfortably inside the gap between background and signal, not fitted to land on 2023/2024
   specifically.
2. For each candidate year, a **specific geo** is only flagged if it's zero in *every* candidate
   year **and** has real nonzero activity both before the earliest and after the latest. This is
   what excludes a geo that permanently stopped (amalgamated, wound down) rather than resumed,
   and why Owen Sound / Stratford / Tillsonburg — whose declines were partial (e.g. Stratford:
   157 → 16 → 0 → 0), not a clean drop to zero — aren't flagged: they fail "zero in every
   candidate year."

Result: **71 geos nulled for Completions, 16 for Absorbed Units**, each for exactly the 2023 +
2024 cells (both dimensions, every category — a zero annual 'All' total implies every row that
year is zero, so detecting on the 'All' row is sufficient to null the rest). Mart-wide
suppression: 14.45% → 14.77%.

**Verified.** Collingwood 2023/2024 Completions: 0 (false zero) → NULL, `is_suppressed`. Owen
Sound/Stratford/Tillsonburg: unchanged (correctly not flagged). Starts and the Ontario province
series: unchanged (the gap doesn't touch them). Under Construction: unchanged, still inflated
(Collingwood: 1,969 → 2,888 → 3,791 → 4,378 units, 2022–2025) — left as-is by design. The
dimension-total build check (previous 2026-10-02 entry) still passes: nulled cells drop out of
both sides of that comparison rather than registering as a mismatch.

**Pending.** Nothing — this closes PROGRESS.md issue 18.

**Refs.** `scripts/build_dmt_scss.py::_find_reporting_gaps`, `::_null_reporting_gaps`.
`tests/test_dmt_scss.py` (6 tests: threshold detection, background-rate rejection, the
never-resumes exclusion, per-metric independence, and the full null-application shape).

---

### 2026-10-05 — SCSS: the gap fix under-covered, plus two more "not collected reads as 0" bugs

**Finding.** A third external review of the 2026-10-04 mart raised six numbered issues and a
handful of FYIs. All six were independently checked against this mart's own data (not taken on
faith) before acting; five held up, one didn't apply as framed.

1. **The 2023-24 gap fix under-covered.** The 2026-10-04 design required a geo to be zero in
   *every* candidate year *and* have real activity both before and after. Verified three
   distinct under-coverage shapes: Essa (first tracked 2023, so no "before" exists — correctly
   excluded, see Why); Kincardine and Lambton Shores (a real-looking 2023 — one stray nonzero
   quarter near their normal annual scale — but a clean zero 2024, excluded because 2023 wasn't
   also clean); Erin and Penetanguishene (decades of near-continuous activity, then zero every
   quarter from 2023 through the latest 2026 data with no recovery yet, excluded for lack of
   "after" evidence). Laird and South Stormont were also checked as a sanity bound on the other
   side: both are naturally lumpy small CSDs with many zero months even in ordinary years —
   confirmed their *annual* zero-rate in 2023/24 isn't actually anomalous relative to their own
   history until 2024 specifically, which is why the fix below still flags their 2024 (matching
   the population-wide signal) without flagging their noisier 2023.
2. **"Not collected" was flagged identically to CMHC's own `**`.** Correct as described —
   `is_suppressed` didn't distinguish this mart's own inference from CMHC's native
   confidentiality withholding.
3. **Length of Construction read exactly 0.0 for all of 1992 and 1993.** Confirmed: 956 of 956
   CMA-level cells in 1992, 902 of 902 in 1993 — every other year 1990-2026 sits at 0.2-1.7%.
   0 months to complete a unit is physically impossible, so this is corrupt by construction,
   not a sampling artifact.
4. **Absorbed Units / Unabsorbed Inventory read 0 for 20 CMAs and dozens of CSDs, always.**
   Confirmed exactly: the 20 CMAs are precisely the 20 quarterly-reporting ones already
   documented (2026-10-04), each 0 for every one of their 94-146 periods; 47 CSDs (Absorbed
   Units) / 55 CSDs (Unabsorbed Inventory) likewise. Checked that Share Absorbed at Completion
   (the related % metric) does NOT have this problem for the same CMAs — it's already 100%
   `**` for them, so CMHC's own suppression already covers it; only the raw unit-count series
   leak a literal 0.
5. **Two CSDs (Grey Highlands, Nipissing, Unorganized, North Part) are 0 for every metric,
   every period in their history.** Confirmed via live HMIP query (not a pull artifact): Grey
   Highlands' own series starts 2023 Q1 and is 0 through 2026 Q2 live; Nipissing starts 2017-01
   and is 0 through 2026-08 live. Also confirmed via `cmas.csv` that Grey Highlands' CMHC
   METCODE (6209) isn't in our CMA lookup at all — cosmetic (its `cma` column reads NULL), not
   related to the zero pattern.
6. **Doc staleness** (stale StatCan table citation, "88-98%" vs the actual 87-98%, the 967b029
   commit description, absorption "sold or rented" wording, `Unknown` market scope, relative
   links outside the repo). Re-checked word for word against the current docs: all but the
   StatCan-comparison-not-yet-run line were already fixed in the 2026-10-04 pass; that review
   was evidently reading an earlier cached copy. The StatCan comparison itself — the reviewer
   reports running it for all 15 of our true (100,000+) CMAs against table 34-10-0154, exact
   match from 2023, within 1% over 1990-2026 outside two named exceptions (Ottawa 2003-2022,
   Kitchener 2019-09) — is recorded in DATAMART_SCSS.md as reported by the review, not
   independently re-run here.

**Why.** (1) The original design's "before AND after" bracket was meant to exclude a geo that
permanently stopped for an unrelated reason. In practice it excluded real victims of the same
gap whose evidence was asymmetric (only before, or only after, or clean in one candidate year
but not the other) at least as often as it excluded a genuine false positive. Given the
candidate *years* are themselves established by a population-wide statistical test (≥10 geos
dropping at once — strong evidence independent of any one geo's history), a specific geo's own
bracket only needs "before" to be reasonably confident the cause is the same, not "after" too.
(3) and (4) are the same underlying failure mode as (1) — CMHC not collecting something reads
as a literal `0` instead of an HTTP-level absence — but surface differently: (1) is specific
geos dropping out in specific years (detected via cross-sectional dropout rate), (3) is every
geo at once in specific years (detected via same-year zero-rate, no per-geo bracket needed),
(4) is specific geos for their *entire* history (detected via lifetime-always-zero, no temporal
signal needed at all — there's no "before" to compare against because the geo was simply never
in that survey's scope).

**Action.**
- `_find_reporting_gaps` redesigned: evaluates each candidate year independently per geo
  (requires only "zero this year AND real activity in some earlier year"), dropping the
  "after" requirement and the "zero in every candidate year simultaneously" requirement.
  Flags 90 geos for Completions (was 71), 29 for Absorbed Units (was 16).
- New `_find_corrupted_zero_years`: per-year zero-rate against a ≥10% threshold (vs. ~1%
  background), metric-agnostic. Flags {1992, 1993} for Length of Construction; nulls every
  cell for that metric in those years, all geographies at once.
- New `_drop_unsurveyed_geos`: for Absorbed Units / Unabsorbed Inventory, drops (not nulls)
  every row for a geo whose value is 0 for literally every period it has. 67 geos dropped for
  Absorbed Units (20 CMA + 47 CSD), 75 for Unabsorbed Inventory (20 CMA + 55 CSD) — rows
  removed because there's no cell CMHC ever meant to fill, unlike a temporary gap.
- New `is_mart_corrected` column (star + all 12 materialized tables): TRUE only for cells this
  mart itself nulled (the three corrections above). Always a subset of `is_suppressed` —
  CMHC's own `**` cells are `is_suppressed` with `is_mart_corrected = FALSE`. `_meta.n_mart_corrected`
  added alongside `n_suppressed`.
- Grey Highlands / Nipissing (finding 5): left untouched. No action taken — there's no
  population-level dropout evidence tying them to the reporting gap, and a lifetime of silence
  from a small, newly-tracked rural area is a weaker signal than the cross-sectional test the
  other three corrections rely on. Documented as a known curiosity (DATAMART_SCSS.md "Column
  conventions" and PROGRESS.md issue 20) rather than nulled or dropped.
- Finding 6: no further doc changes needed beyond incorporating the StatCan comparison result
  and the three fixes above into DATAMART_SCSS.md / SCSS_GUIDE.md / PROGRESS.md.

**Verified post-fix.** Essa, Laird's 2023, Kincardine's 2023, Lambton Shores' 2023: still
correctly real/unflagged. Kincardine's 2024, Lambton Shores' 2024, Erin, Penetanguishene,
Laird's 2024: now correctly flagged. Grey Highlands / Nipissing: `is_mart_corrected = FALSE`
throughout, rows still present. Toronto `absorbed_units_by_dwelling_type`: still 2,200 rows.
Collingwood `absorbed_units_by_dwelling_type`: 0 rows (was present-but-zero before this fix).
`is_mart_corrected` is a strict subset of `is_suppressed` mart-wide (0 counterexamples).
Mart-wide: `is_suppressed` 14.77% → 15.59%, `is_mart_corrected` 1.07% of all rows. All 95
tests pass (11 covering this entry's three correction functions).

**Pending.** Nothing from this review's six numbered issues. The FYI items (Ottawa vs.
34-10-0154, CA-vs-CSD-sum mismatches, Length of Construction outlier highs) are recorded in
DATAMART_SCSS.md "FYI: unexplained, probably not bugs" and PROGRESS.md issue 21 — explicitly
not bugs per the review, not actioned.

**Refs.** `scripts/build_dmt_scss.py::_find_reporting_gaps`, `::_find_corrupted_zero_years`,
`::_drop_unsurveyed_geos`, `::_null_cells`. `tests/test_dmt_scss.py` (11 tests covering all
three correction types, including the per-year-independent and before-only redesign). Live HMIP
verification: `cmhc.hmip.fetch_table` against CSDUID 3542015 (Grey Highlands) and 3548094
(Nipissing).
